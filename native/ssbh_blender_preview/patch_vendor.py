"""Apply the viewport's small renderer extensions to the pinned Ultimate Studio vendor copy.

Safe to run more than once. Every replacement must match exactly, so a renderer
update that moves the code fails here instead of silently losing a feature.
"""
from pathlib import Path


def patch(root, file, old, new, count=1):
    path = root / file
    text = path.read_text(encoding="utf-8")
    if new in text:
        return
    if text.count(old) != count:
        raise RuntimeError(f"Unexpected vendor source: {path}\n{old}")
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def patch_mesh_transforms(root):
    """Blender moves an object's rest geometry and then lets the armature deform it,
    so the object transform goes before skinning and bone parenting."""
    skinning = "shader/skinning.wgsl"
    patch(root, skinning, "    parent_index: vec4<i32>\n", "    parent_index: vec4<i32>,\n    object_transform: mat4x4<f32>,\n    normal_transform: mat4x4<f32>,\n")
    patch(root, skinning, """    var position = vertex.position0.xyz;
    var normal = vertex.normal0.xyz;
    var tangent = vertex.tangent0.xyz;
""", """    let rest_position = (mesh_object_info.object_transform * vec4(vertex.position0.xyz, 1.0)).xyz;
    let rest_normal = (mesh_object_info.normal_transform * vec4(vertex.normal0.xyz, 0.0)).xyz;
    let rest_tangent = (mesh_object_info.object_transform * vec4(vertex.tangent0.xyz, 0.0)).xyz;
    var position = rest_position;
    var normal = rest_normal;
    var tangent = rest_tangent;
""")
    patch(root, skinning, "(transforms.transforms[bone_index] * vec4(vertex.position0.xyz, 1.0)",
          "(transforms.transforms[bone_index] * vec4(rest_position, 1.0)")
    patch(root, skinning, "(transforms.transforms_inv_transpose[bone_index] * vec4(vertex.normal0.xyz, 0.0)",
          "(transforms.transforms_inv_transpose[bone_index] * vec4(rest_normal, 0.0)")
    patch(root, skinning, "(transforms.transforms_inv_transpose[bone_index] * vec4(vertex.tangent0.xyz, 0.0)",
          "(transforms.transforms_inv_transpose[bone_index] * vec4(rest_tangent, 0.0)")

    creation = "model/mesh_creation.rs"
    patch(root, creation, "                parent_index: glam::IVec4::new(parent_index(parent_bone_index), -1, -1, -1),\n            }],\n            wgpu::BufferUsages::UNIFORM,", """                parent_index: glam::IVec4::new(parent_index(parent_bone_index), -1, -1, -1),
                object_transform: glam::Mat4::IDENTITY,
                normal_transform: glam::Mat4::IDENTITY,
            }],
            wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,""")
    patch(root, creation, "            mesh_object_info_bind_group,\n", "            mesh_object_info_bind_group,\n            mesh_object_info_buffer,\n")
    patch(root, "model.rs", "    mesh_object_info_bind_group: crate::shader::skinning::bind_groups::BindGroup2,\n",
          "    mesh_object_info_bind_group: crate::shader::skinning::bind_groups::BindGroup2,\n    mesh_object_info_buffer: wgpu::Buffer,\n")


def patch_pose_updates(root):
    patch(root, "model.rs", "    /// Creates the data for rendering the collisions in `swing_prc`.", """    /// Move a mesh like Blender: in armature rest space, before deformation.
    pub fn set_mesh_object_transform(
        &self,
        queue: &wgpu::Queue,
        mesh_index: usize,
        transform: glam::Mat4,
    ) {
        let Some(mesh) = self.meshes.get(mesh_index) else {
            return;
        };
        queue.write_buffer(
            &mesh.mesh_object_info_buffer,
            0,
            bytemuck::bytes_of(&crate::shader::skinning::MeshObjectInfo {
                parent_index: ivec4(
                    mesh.parent_bone_index.map(|i| i as i32).unwrap_or(-1),
                    -1,
                    -1,
                    -1,
                ),
                object_transform: transform,
                normal_transform: transform.inverse().transpose(),
            }),
        );
        self.skinning_dirty
            .store(true, std::sync::atomic::Ordering::Relaxed);
    }

    /// Fast path for Smash Viewport: reuse precomputed inverse rest matrices and
    /// skip debug skeleton joint uploads (Blender draws the skeleton).
    pub fn apply_world_transforms_fast(
        &mut self,
        queue: &wgpu::Queue,
        rest_inv: &[glam::Mat4],
        mutate: impl FnOnce(&mut [glam::Mat4; crate::animation::MAX_BONE_COUNT]) -> bool,
    ) {
        // Most stage models never move, so an unchanged pose is not skinned again.
        if !mutate(&mut self.animation_transforms.world_transforms) {
            return;
        }
        let count = rest_inv.len().min(crate::animation::MAX_BONE_COUNT);
        for i in 0..count {
            let anim_transform = self.animation_transforms.world_transforms[i] * rest_inv[i];
            self.animation_transforms
                .animated_world_transforms
                .transforms[i] = anim_transform;
            self.animation_transforms
                .animated_world_transforms
                .transforms_inv_transpose[i] = anim_transform.inverse().transpose();
        }
        queue.write_data(
            &self.transforms.skinning_transforms,
            &[self.animation_transforms.animated_world_transforms],
        );
        self.skinning_dirty
            .store(true, std::sync::atomic::Ordering::Relaxed);
    }

    /// Creates the data for rendering the collisions in `swing_prc`.""")
    # Hidden meshes keep their old vertices, so skin them again once they are shown.
    patch(root, "model.rs", """    // Assume the pipeline is already set.
    for mesh in meshes {
        crate::shader::skinning::set_bind_groups(""", """    // Assume the pipeline is already set.
    for mesh in meshes.iter().filter(|m| m.is_visible) {
        crate::shader::skinning::set_bind_groups(""")
    patch(root, "model.rs", "    pub(crate) fn needs_skinning(&self, settings_gen: u64) -> bool {", """    /// Skin this model again on the next frame. Call after showing a hidden mesh.
    pub fn mark_skinning_dirty(&self) {
        self.skinning_dirty
            .store(true, std::sync::atomic::Ordering::Relaxed);
    }

    pub(crate) fn needs_skinning(&self, settings_gen: u64) -> bool {""")


def patch_opaque_coverage(root):
    """Opaque draw calls cover the framebuffer even when animated material alpha is zero.
    Alpha to coverage materials keep their alpha, which is what cuts them out."""
    patch(root, "uniforms.rs", "    let lighting_settings = program", """    let alpha_to_coverage = material
        .blend_states
        .first()
        .map(|b| b.data.alpha_sample_to_coverage)
        .unwrap_or(false);
    let mut shader_settings = shader_settings;
    shader_settings.w = (material.shader_label.ends_with("_opaque") && !alpha_to_coverage) as u32;

    let lighting_settings = program""")
    patch(root, "shader/model.wgsl", """fn ApplyCharacterColorCorrection(color: vec4<f32>) -> vec4<f32> {
""", """fn ApplyCharacterColorCorrection(in_color: vec4<f32>) -> vec4<f32> {
    // Preserve coverage for the viewport compositor and transparent captures.
    var color = in_color;
    if per_material.shader_settings.w == 1u {
        color.a = 1.0;
    }
""")


def patch_unused_targets(root):
    """Blender draws bones, outlines and selections itself. The studio's targets for
    them are never written here, so keep them at one pixel."""
    for name, args in (
        ("skel_depth", None),
        ("material_mask", None), ("material_mask_msaa", None),
        ("skel_color", None), ("skel_mask", None), ("skel_outlines", None),
        ("silhouette_mask", None), ("silhouette_outlines", None),
    ):
        path = root / "renderer.rs"
        text = path.read_text(encoding="utf-8")
        start = text.index(f"        let {name} =", text.index("impl PassInfo {"))
        end = text.index(";", start)
        block = text[start:end]
        if "unused_size" in block:
            continue
        lines = block.replace("width,", "unused_size,").replace("height,", "unused_size,")
        if lines.count("unused_size") != 2:
            raise RuntimeError(f"Unexpected vendor source: {path} {name}")
        path.write_text(text[:start] + lines + text[end:], encoding="utf-8", newline="\n")
    patch(root, "renderer.rs", "        let depth_msaa = create_depth(device, width, height, MSAA_SAMPLE_COUNT);\n",
          "        let unused_size = 1;\n        let depth_msaa = create_depth(device, width, height, MSAA_SAMPLE_COUNT);\n")


def patch_lazy_pipelines(root):
    """Compiling a pipeline takes up to a second. Build the debug, overlay and
    invalid-material ones on first use; the viewport usually needs none of them."""
    renderer = "renderer.rs"
    patch(root, "model/pipeline.rs", "// Create some helper structs to simplify the function signatures.\n", """/// A value created by its closure on first use.
pub type Lazy<T> = std::sync::LazyLock<T, Box<dyn FnOnce() -> T + Send + Sync>>;

pub fn lazy<T>(create: impl FnOnce() -> T + Send + Sync + 'static) -> Lazy<T> {
    std::sync::LazyLock::new(Box::new(create))
}

// Create some helper structs to simplify the function signatures.
""")
    model_args = "&device, &model_shader, &model_layout"
    lazy = {
        "invalid_shader_pipeline": f"invalid_shader_pipeline({model_args})",
        "invalid_attributes_pipeline": f"invalid_attributes_pipeline({model_args})",
        "debug_pipeline": f"debug_pipeline({model_args})",
        "silhouette_pipeline": f"silhouette_pipeline({model_args}, surface_format)",
        "outline_pipeline": "create_outline_pipeline(&device, surface_format)",
        "uv_pipeline": f"uv_pipeline({model_args}, surface_format)",
        "wireframe_pipeline": f"wireframe_pipeline({model_args})",
        "selected_material_pipeline": f"selected_material_pipeline({model_args})",
        "swing_pipeline_mirrored": "swing_pipeline(&device, surface_format, true)",
        "swing_pipeline": "swing_pipeline(&device, surface_format, false)",
        "bone_pipelines": "BonePipelines::new(&device, RGBA_COLOR_FORMAT)",
    }
    for name, create in lazy.items():
        kind = "BonePipelines" if name == "bone_pipelines" else "wgpu::RenderPipeline"
        patch(root, renderer, f"    {name}: {kind},\n", f"    {name}: Lazy<{kind}>,\n")
        path = root / renderer
        text = path.read_text(encoding="utf-8")
        start = text.index(f"        let {name} =", text.index("impl SsbhRenderer {"))
        end = text.index(";\n", start) + 2
        if "lazy(" in text[start:end]:
            continue
        clones = "let device = device.clone();"
        if "model_shader" in create:
            clones += " let model_shader = model_shader.clone(); let model_layout = model_layout.clone();"
        block = f"        let {name} = {{ {clones} lazy(move || {create}) }};\n"
        path.write_text(text[:start] + block + text[end:], encoding="utf-8", newline="\n")
    for name in ("invalid_shader_pipeline", "invalid_attributes_pipeline"):
        patch(root, "model.rs", f"        {name}: &'a wgpu::RenderPipeline,\n",
              f"        {name}: &'a pipeline::Lazy<wgpu::RenderPipeline>,\n")
    # Blender poses are never drawn with a mirroring model transform.
    patch(root, "model/pipeline.rs", "    for invert in [false, true] {\n", "    for invert in [false] {\n")
    patch(root, "model/mesh_creation.rs", "                [false, true].map(|invert| {\n", "                [false].map(|invert| {\n")


def patch_ambient_probes(root):
    """Shaders inline the stage probe lookup at every use, up to 12 times, which makes
    each one take seconds to compile. Look the probes up once per vertex or pixel."""
    shader = "shader/model.wgsl"
    call = "SampleAmbientCoefficients({position}, per_model.ambient_dimensions, per_model.ambient_min, per_model.ambient_spacing, 0u)"
    patch(root, "shadergen.rs", f"""                let position = if prefix == VERTEX_VAR_PREFIX {{
                    "model_position.xyz"
                }} else {{
                    "in.world_position"
                }};
                write!(wgsl, "{call}[{{index}}]").unwrap();
""", """                write!(wgsl, "{GENERATED_AMBIENT}[{index}]").unwrap();
""")
    patch(root, "shadergen.rs", "const GENERATED_WORLD_MATRIX: &str = \"generated_world_matrix\";\n",
          f"""const GENERATED_WORLD_MATRIX: &str = "generated_world_matrix";
/// The ambient probes at the vertex or pixel, looked up once by [with_ambient].
const GENERATED_AMBIENT: &str = "generated_ambient";

/// Look the ambient probes up before `assignments`, if they are used at all.
fn with_ambient(assignments: String, position: &str) -> String {{
    if !assignments.contains(GENERATED_AMBIENT) {{
        return assignments;
    }}
    format!("let {{GENERATED_AMBIENT}} = {call};\\n{{assignments}}")
}}
""")
    patch(root, "shadergen.rs", "let vertex_assignments = vertex_assignments_wgsl(program);",
          'let vertex_assignments =\n            with_ambient(vertex_assignments_wgsl(program), "model_position.xyz");')
    patch(root, "shadergen.rs", "let fragment_assignments = fragment_assignments_wgsl(program);",
          'let fragment_assignments =\n            with_ambient(fragment_assignments_wgsl(program), "in.world_position");')
    patch(root, "shadergen.rs", 'result.starts_with("SampleAmbientCoefficients(in.world_position")',
          "result.starts_with(GENERATED_AMBIENT)")
    # Keep the buffer in the generated bind group layout.
    patch(root, shader, "    _unused = f32(arrayLength(&adj_data));\n",
          "    _unused = f32(arrayLength(&adj_data));\n    _unused = ambient_probes[0].x;\n")


def patch_skinning_buffer(root):
    """The default DirectX compiler needs two seconds for a dynamically indexed uniform
    array of matrices, and a few hundredths for the same data in a storage buffer."""
    patch(root, "shader/skinning.wgsl", "var<uniform> transforms: AnimatedWorldTransforms;",
          "var<storage, read> transforms: AnimatedWorldTransforms;")
    old = """            &[animation_transforms.animated_world_transforms],
            wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
"""
    patch(root, "model/mesh_creation.rs", old, old.replace("UNIFORM", "STORAGE"))


def patch_shader_code_memory(root):
    """The expanded code of every shader in the game takes over 200 MB, and only
    compiling a new shader reads it. Keep the metadata, and let the caller drop the code."""
    patch(root, "shader_database.rs", "    /// Get the shader with the specified `shader_label` while", """    /// Everything except the shader code.
    pub(crate) fn metadata(&self) -> Self {
        let program = |p: &ShaderProgram| ShaderProgram {
            discard: p.discard,
            premultiplied: p.premultiplied,
            receives_shadow: p.receives_shadow,
            sh: p.sh,
            lighting: p.lighting,
            anisotropic_rotation: p.anisotropic_rotation,
            renormal: p.renormal,
            attributes: p.attributes.clone(),
            parameters: p.parameters.clone(),
            complexity: p.complexity,
            exprs: Default::default(),
        };
        Self(smush_shader::ShaderDatabase::from_programs(
            self.0
                .programs
                .iter()
                .map(|(k, p)| (k.clone(), program(p)))
                .collect(),
        ))
    }

    /// Get the shader with the specified `shader_label` while""")
    patch(root, "lib.rs", "    database: ShaderDatabase,\n", """    /// Metadata only. See [SharedRenderData::shader_code].
    database: ShaderDatabase,
    shader_code: std::sync::Mutex<Option<std::sync::Arc<ShaderDatabase>>>,
""")
    patch(root, "lib.rs", """        let default_sampler = device.create_sampler(&wgpu::SamplerDescriptor::default());
        Self {
""", """        let default_sampler = device.create_sampler(&wgpu::SamplerDescriptor::default());
        let shader_code = ShaderDatabase::new();
        Self {
""")
    patch(root, "lib.rs", "            database: ShaderDatabase::new(),\n", """            database: shader_code.metadata(),
            shader_code: std::sync::Mutex::new(Some(std::sync::Arc::new(shader_code))),
""")
    patch(root, "lib.rs", "    pub(crate) fn get_or_create_sampler(\n", """    /// The database with shader code, parsed again if it was released.
    pub(crate) fn shader_code(&self) -> std::sync::Arc<ShaderDatabase> {
        self.shader_code
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get_or_insert_with(|| std::sync::Arc::new(ShaderDatabase::new()))
            .clone()
    }

    /// Free the shader code after loading models. Compiled shaders are kept.
    pub fn release_shader_code(&self) {
        let code = self
            .shader_code
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take();
        if let Some(code) = code {
            // Freeing this many small allocations takes a moment.
            std::thread::spawn(move || drop(code));
        }
    }

    pub(crate) fn get_or_create_sampler(
""")
    patch(root, "model/pipeline.rs", "    let created = if let Some(program) = shared_data.database.get(&key.shader_label) {\n",
          "    let created = if shared_data.database.get(&key.shader_label).is_some() {\n")
    patch(root, "model/pipeline.rs", "            let shader_wgsl = ShaderWgsl::new(program);\n", """            let code = shared_data.shader_code();
            let program = code.get(&key.shader_label).unwrap();
            let shader_wgsl = ShaderWgsl::new(program);
""")


def main():
    root = Path(__file__).resolve().parent.parent / "vendor/ssbh_wgpu/ssbh_wgpu/src"
    patch_mesh_transforms(root)
    patch_pose_updates(root)
    patch_opaque_coverage(root)
    patch_unused_targets(root)
    patch_lazy_pipelines(root)
    patch_ambient_probes(root)
    patch_skinning_buffer(root)
    patch_shader_code_memory(root)


if __name__ == "__main__":
    main()
